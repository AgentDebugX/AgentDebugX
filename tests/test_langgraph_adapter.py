"""LangGraph metadata on adapter events, and opt-in node-run events.

Both exist so that a step in a trace can be mapped to the checkpoint taken before it: the
one at the step's langgraph_step - 1.

No model and no network: nodes are plain functions and the only tool is a fake.
The agent under test is planner -> researcher -> writer; the researcher calls the tool.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Tuple, TypedDict

import pytest

pytest.importorskip('langgraph')

from langchain_core.tools import tool  # noqa: E402
from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402
from langgraph.types import interrupt  # noqa: E402

from agentdebug import AgentDebug, JsonlTraceStore  # noqa: E402
from agentdebug.adapters.langgraph import LangChainCallbackAdapter  # noqa: E402
from agentdebug.schema import AgentEvent, AgentTrajectory, EventType, model_to_json  # noqa: E402

QUESTION = 'What should I pack for Paris?'
WEATHER = {'Paris': 'rain', 'Rome': 'sun'}


@tool
def weather(city: str) -> str:
    """Fake weather lookup; raises KeyError for a city it does not know."""
    return f'{city}: {WEATHER[city]}'


class Trip(TypedDict, total=False):
    question: str
    plan: str
    facts: str
    answer: str


def city_in(text: str) -> str:
    return text.rsplit(' ', 1)[-1].strip('?')


def trip_graph(planned_city: str) -> Any:
    def planner(state: Trip) -> Dict[str, Any]:
        return {'plan': f'weather in {planned_city}'}  # the fault: ignores the question

    def researcher(state: Trip) -> Dict[str, Any]:
        return {'facts': weather.invoke({'city': city_in(state['plan'])})}

    def writer(state: Trip) -> Dict[str, Any]:
        return {'answer': f"Pack for {state['facts']}"}

    builder = StateGraph(Trip)
    builder.add_node('planner', planner)
    builder.add_node('researcher', researcher)
    builder.add_node('writer', writer)
    builder.add_edge(START, 'planner')
    builder.add_edge('planner', 'researcher')
    builder.add_edge('researcher', 'writer')
    builder.add_edge('writer', END)
    return builder.compile(checkpointer=InMemorySaver())


def run_traced(
    graph: Any,
    thread_id: str,
    tmp_path: Path,
    graph_input: Dict[str, Any],
    **adapter_options: Any,
) -> Tuple[AgentTrajectory, Dict[str, Any], Any]:
    """Run once under the adapter; return the trace, the run's final config, and output."""
    debugger = AgentDebug(store=JsonlTraceStore(str(tmp_path / 'traces.jsonl')))
    trajectory = debugger.start_trace(goal=QUESTION, framework='langgraph')
    handler = LangChainCallbackAdapter(debugger, trajectory, **adapter_options)
    config = {'configurable': {'thread_id': thread_id}}
    output: Any = None
    try:
        output = graph.invoke(graph_input, {**config, 'callbacks': [handler]})
    except KeyError:
        pass  # the crash case: the failure under attribution
    return trajectory, graph.get_state(config).config, output


def node_events(trajectory: AgentTrajectory) -> List[AgentEvent]:
    return [
        event
        for event in trajectory.events
        if event.metadata.get('event_class') == '_on_node_start'
    ]


# --- capture ---------------------------------------------------------------------------


def test_adapter_records_each_node_run_with_the_step_its_checkpoint_needs(
    tmp_path: Path,
) -> None:
    trajectory, _, _ = run_traced(
        trip_graph('Rome'),
        'capture',
        tmp_path,
        {'question': QUESTION},
        record_node_runs=True,
    )

    nodes = node_events(trajectory)
    assert [(e.agent_name, e.metadata['langgraph_step']) for e in nodes] == [
        ('planner', 1),
        ('researcher', 2),
        ('writer', 3),
    ]
    assert all(e.event_type == EventType.AGENT_STEP for e in nodes)
    assert all(e.metadata['thread_id'] == 'capture' for e in nodes)
    assert nodes[0].input == {'question': QUESTION}
    assert nodes[0].output == {'plan': 'weather in Rome'}
    # Inner events carry their node run too, end events included (their callbacks get
    # no metadata of their own).
    tool_events = [
        e
        for e in trajectory.events
        if e.event_type in (EventType.TOOL_CALL, EventType.TOOL_RESULT)
    ]
    assert len(tool_events) == 2
    assert {
        (e.metadata['langgraph_node'], e.metadata['langgraph_step']) for e in tool_events
    } == {('researcher', 2)}
    assert not any(e.agent_name.startswith('__') for e in trajectory.events)
    model_to_json(trajectory)  # still serializable


def test_node_runs_are_recorded_only_on_request_but_events_are_always_tagged(
    tmp_path: Path,
) -> None:
    trajectory, _, _ = run_traced(
        trip_graph('Rome'), 'default', tmp_path, {'question': QUESTION}
    )

    assert node_events(trajectory) == []
    recorded = [e for e in trajectory.events if 'event_class' in e.metadata]
    assert {e.metadata['thread_id'] for e in recorded} == {'default'}
    assert [
        (e.event_type, e.metadata.get('langgraph_node'), e.metadata.get('langgraph_step'))
        for e in recorded
    ] == [
        (EventType.AGENT_STEP, None, None),  # the graph run itself
        (EventType.TOOL_CALL, 'researcher', 2),
        (EventType.TOOL_RESULT, 'researcher', 2),
        (EventType.OBSERVATION, None, None),
    ]


def test_adapter_does_not_mark_an_interrupted_node_as_failed(tmp_path: Path) -> None:
    def ask(state: Trip) -> Dict[str, Any]:
        return {'answer': interrupt('approve the packing list?')}

    builder = StateGraph(Trip)
    builder.add_node('ask', ask)
    builder.add_edge(START, 'ask')
    builder.add_edge('ask', END)
    graph = builder.compile(checkpointer=InMemorySaver())

    trajectory, _, output = run_traced(
        graph, 'hitl', tmp_path, {'question': QUESTION}, record_node_runs=True
    )

    assert '__interrupt__' in output
    assert [(e.agent_name, e.error) for e in node_events(trajectory)] == [('ask', None)]
