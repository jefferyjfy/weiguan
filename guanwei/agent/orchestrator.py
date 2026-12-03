import json
from guanwei.memory.state import Investigation

from guanwei.config import MAX_AGENT_TURNS, MAX_OUTPUT_TOKENS
from guanwei.agent.prompts import CI_FULL_INSTRUCTIONS, CI_INSTRUCTIONS, INSTRUCTIONS
from guanwei.retrieval.ci_context import number_lines, prepare_ci_context
from guanwei.tools.registry import SEARCH
from guanwei.tools.executor import execute_search
from guanwei.retrieval.runbooks import retrieve_with_trace


def read_full_ci(client, model, question, log):
    content = json.dumps({"question": question, "log": number_lines(log)}, ensure_ascii=False)
    response = client.responses.create(
        model=model, instructions=CI_FULL_INSTRUCTIONS,
        input=[{"role": "user", "content": content}], store=False, max_output_tokens=MAX_OUTPUT_TOKENS,
    )
    if response.status != "completed" or not response.output_text.strip():
        raise RuntimeError("Missing completed CI answer")
    if any(item.type == "function_call" for item in getattr(response, "output", ())):
        raise ValueError("Unexpected tool request")
    return {"answer": response.output_text, "model": response.model}


def run_agent(client, model, question, log, *, ci=False):
    initial = question
    if ci:
        context = prepare_ci_context(log)
        if context["ci_route"] == "full":
            return {**context, **read_full_ci(client, model, question, log),
                    "tool_calls": [], "model_calls": 1}
        # Scores are useful for inspection but are not probabilities of a root cause.
        initial = json.dumps({
            "question": question,
            "ci_evidence": [{"line": e["line"], "text": e["text"]} for e in context["ci_evidence"]],
        }, ensure_ascii=False)

    try:
        from langgraph.graph import StateGraph, START, END
    except ModuleNotFoundError as exc:
        if exc.name != "langgraph":
            raise
        StateGraph = None

    def ask(state):
        turn = state["turn"]
        choice = "auto"
        if turn == MAX_AGENT_TURNS - 1:
            choice = "none"
        elif not ci and turn == 0:
            choice = "required"
        response = client.responses.create(
            model=model, instructions=CI_INSTRUCTIONS if ci else INSTRUCTIONS,
            input=state["history"], tools=[SEARCH],
            tool_choice=choice, parallel_tool_calls=False, store=False,
            include=["reasoning.encrypted_content"], max_output_tokens=MAX_OUTPUT_TOKENS,
        )
        if response.status != "completed":
            raise RuntimeError("Incomplete agent response")
        calls = [item for item in response.output if item.type == "function_call"]
        if calls:
            if turn == MAX_AGENT_TURNS - 1 or len(calls) != 1 or calls[0].name != "search_logs":
                raise ValueError("Unexpected tool request")
            return {"response": response, "call": calls[0]}
        if (not ci and not state["trace"]) or not response.output_text.strip():
            raise RuntimeError("Missing investigation or final answer")
        result = {"answer": response.output_text, "tool_calls": state["trace"],
                  "model": response.model}
        if ci:
            result.update(context, model_calls=turn + 1)
        return {"result": result}

    def search(state):
        call = state["call"]
        query, evidence = execute_search(call, log)
        if ci:
            retrieval = {"mode": "ci_literal_search"}
        else:
            text = question + "\n" + "\n".join(hit["text"] for hit in evidence["hits"])
            matches = retrieve_with_trace(text)
            evidence["runbooks"] = matches["runbooks"]
            retrieval = matches["retrieval"]
        output = {"type": "function_call_output", "call_id": call.call_id,
                  "output": json.dumps(evidence, ensure_ascii=False)}
        return {"history": [*state["history"], *state["response"].output, output],
                "trace": [*state["trace"], {"tool": call.name, "query": query,
                                          "retrieval": retrieval, **evidence}],
                "turn": state["turn"] + 1}

    state = {"history": [{"role": "user", "content": initial}], "trace": [], "turn": 0}
    if StateGraph is None:
        while True:
            state.update(ask(state))
            if "result" in state:
                return state["result"]
            state.update(search(state))

    graph = StateGraph(Investigation)
    graph.add_node("model", ask)
    graph.add_node("search", search)
    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", lambda s: "done" if "result" in s else "search",
                                {"done": END, "search": "search"})
    graph.add_edge("search", "model")
    return graph.compile().invoke(state)["result"]
