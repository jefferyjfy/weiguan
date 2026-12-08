import json
from guanwei.memory.state import Investigation

from guanwei.config import MAX_AGENT_TURNS, MAX_OUTPUT_TOKENS
from guanwei.agent.prompts import CI_FULL_INSTRUCTIONS, CI_INSTRUCTIONS, INSTRUCTIONS
from guanwei.retrieval.ci_context import number_lines, prepare_ci_context
from guanwei.tools.registry import LOG_TOOLS, LOG_TOOL_NAMES
from guanwei.tools.executor import SearchArgumentError, execute_search, execute_window
from guanwei.retrieval.runbooks import retrieve_with_trace
from guanwei.models.client import create_response, is_sdk_client
from guanwei.security.limits import audit_tool
from guanwei.security.redaction import redact


def read_full_ci(client, model, question, log, *, memories=None):
    payload = {"question": redact(question), "log": number_lines(redact(log))}
    if memories:
        payload["historical_memories_reference_only"] = [redact(str(m)) for m in memories]
    content = json.dumps(payload, ensure_ascii=False)
    response = create_response(
        client,
        model=model, instructions=CI_FULL_INSTRUCTIONS,
        input=[{"role": "user", "content": content}], store=False, max_output_tokens=MAX_OUTPUT_TOKENS,
    )
    if response.status != "completed" or not response.output_text.strip():
        raise RuntimeError("Missing completed CI answer")
    if any(item.type == "function_call" for item in getattr(response, "output", ())):
        raise ValueError("Unexpected tool request")
    return {"answer": redact(response.output_text), "model": response.model}


def run_agent(client, model, question, log, *, ci=False, memories=None):
    question, log = redact(question), redact(log)
    safe_memories = [redact(str(m)) for m in memories] if memories else None
    initial = question
    if ci:
        context = prepare_ci_context(log)
        if context["ci_route"] == "full":
            return {**context, **read_full_ci(client, model, question, log, memories=safe_memories),
                    "tool_calls": [], "model_calls": 1}
        # Scores are useful for inspection but are not probabilities of a root cause.
        payload = {
            "question": question,
            "ci_evidence": [{"line": e["line"], "text": e["text"]} for e in context["ci_evidence"]],
        }
        if safe_memories:
            payload["historical_memories_reference_only"] = safe_memories
        initial = json.dumps(payload, ensure_ascii=False)
    elif safe_memories:
        initial = json.dumps({
            "question": question,
            "historical_memories_reference_only": safe_memories,
        }, ensure_ascii=False)

    try:
        from langgraph.graph import StateGraph, START, END
    except ModuleNotFoundError as exc:
        if exc.name != "langgraph":
            raise
        StateGraph = None

    def incomplete_search(state, model_calls):
        result = {"answer": "日志检索参数校验失败，本次未能完成诊断。请人工核对原始日志中的报错行。",
                  "degraded_reason": "invalid_tool_arguments", "model": model,
                  "tool_calls": state["trace"]}
        if ci:
            result.update(context, model_calls=model_calls)
        return {"result": result}

    def ask(state):
        turn = state["turn"]
        choice = "auto"
        if turn == MAX_AGENT_TURNS - 1:
            choice = "none"
        elif (not ci and turn == 0) or turn == state.get("repair_turn"):
            choice = "required"
        response = create_response(
            client,
            model=model, instructions=CI_INSTRUCTIONS if ci else INSTRUCTIONS,
            input=state["history"], tools=LOG_TOOLS,
            tool_choice=choice, parallel_tool_calls=False, store=False,
            include=["reasoning.encrypted_content"], max_output_tokens=MAX_OUTPUT_TOKENS,
        )
        if response.status != "completed":
            raise RuntimeError("Incomplete agent response")
        calls = [item for item in response.output if item.type == "function_call"]
        if calls:
            if turn == MAX_AGENT_TURNS - 1 or len(calls) != 1 or calls[0].name not in LOG_TOOL_NAMES:
                raise ValueError("Unexpected tool request")
            return {"response": response, "call": calls[0]}
        if turn == state.get("repair_turn"):
            return incomplete_search(state, turn + 1)
        if (not ci and not state["trace"]) or not response.output_text.strip():
            raise RuntimeError("Missing investigation or final answer")
        result = {"answer": redact(response.output_text), "tool_calls": state["trace"],
                  "model": response.model}
        if ci:
            result.update(context, model_calls=turn + 1)
        return {"result": result}

    def search(state):
        call = state["call"]
        audit_tool(call.name, local_fallback=is_sdk_client(client))
        next_turn = state["turn"] + 1
        try:
            if call.name == "read_log_window":
                arguments, evidence = execute_window(call, log)
            else:
                query, evidence = execute_search(call, log)
                arguments = {"query": redact(query)}
        except SearchArgumentError as exc:
            # Reserve the final model turn for the answer after a successful repair.
            if "repair_turn" in state or next_turn >= MAX_AGENT_TURNS - 1:
                return incomplete_search(state, next_turn)
            arguments = {}
            evidence = {"error": {"code": exc.code, "message": str(exc)},
                        "action": f"Retry {call.name} using its declared parameters."}
            update = {"repair_turn": next_turn}
        else:
            if call.name == "read_log_window":
                retrieval = {"mode": "log_window"}
            elif ci:
                retrieval = {"mode": "ci_literal_search"}
            else:
                text = question + "\n" + "\n".join(hit["text"] for hit in evidence["hits"])
                matches = retrieve_with_trace(text)
                evidence["runbooks"] = matches["runbooks"]
                retrieval = matches["retrieval"]
            update = {"trace": [*state["trace"], {"tool": call.name, **arguments,
                                                  "retrieval": retrieval, **evidence}]}
        # Keep reasoning items for the Responses API, but never replay rejected
        # fields or raw model-generated credentials in the next request.
        safe_call = {"type": "function_call", "call_id": call.call_id, "name": call.name,
                     "arguments": json.dumps(arguments, ensure_ascii=False)}
        items = [safe_call if item.type == "function_call" else item for item in state["response"].output]
        output = {"type": "function_call_output", "call_id": call.call_id,
                  "output": json.dumps(evidence, ensure_ascii=False)}
        return {**update, "history": [*state["history"], *items, output],
                "turn": next_turn}

    state = {"history": [{"role": "user", "content": initial}], "trace": [], "turn": 0}
    if StateGraph is None:
        while "result" not in state:
            state.update(ask(state))
            if "result" not in state:
                state.update(search(state))
        return state["result"]

    graph = StateGraph(Investigation)
    graph.add_node("model", ask)
    graph.add_node("search", search)
    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", lambda s: "done" if "result" in s else "search",
                                {"done": END, "search": "search"})
    graph.add_conditional_edges("search", lambda s: "done" if "result" in s else "model",
                                {"done": END, "model": "model"})
    return graph.compile().invoke(state)["result"]
