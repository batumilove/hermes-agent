"""/goal: a standing objective the agent keeps working toward, judged after every turn.

- ``manager``: goal state and its persistence, the judge and contracts, and
  ``GoalManager`` (the one object every surface drives, through ``hermes_cli.goal_command``).
- ``gates``: quality gates and frozen files in the session workspace.
- ``claims``: completion claim detection, verification result selection and feedback sanitization.
- ``prompts``: goal prompt templates.
- ``judge_route``: binds an agent's own model route around a judge call that runs between its turns.
- ``kanban_loop``: the kanban worker goal loop (a goal-mode worker driven turn by turn until it
  finishes its card), judged by ``manager``'s judge.
- ``stall_recovery``: conservative stalled-goal detection (dry-run audit) and safe bounded recovery.
- ``continuation``: durable pending goal continuation state and CAS persistence helpers.
- ``rotation``: a judged goal or loop write that raced a rotating compression lands on the continuation.
- ``wait_wake``: the store-wide scan for goals parked on a wait barrier, for an owner with no viewer to
  re-read them between turns.
"""
from hermes_cli.goals.gates import GoalGate, run_gate
from hermes_cli.goals.judge_route import judge_on_agent_route
from hermes_cli.goals.kanban_loop import (
    KANBAN_GOAL_CONTINUATION_TEMPLATE,
    KANBAN_GOAL_FINALIZE_TEMPLATE,
    run_kanban_goal_loop,
)
from hermes_cli.goals.manager import (
    BLOCKED_VERDICTS,
    CONTINUATION_PROMPT_TEMPLATE,
    CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE,
    CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE,
    DEFAULT_JUDGE_TIMEOUT,
    DEFAULT_MAX_TURNS,
    DEFAULT_MAX_UNSUPPORTED_COMPLETION_CLAIMS,
    DRAFT_CONTRACT_SYSTEM_PROMPT,
    GOAL_ALREADY_SEEN_KICK,
    STALLED_PAUSE_PREFIX,
    GoalContract,
    GoalManager,
    GoalState,
    JUDGE_USER_PROMPT_TEMPLATE,
    JUDGE_USER_PROMPT_WITH_CONTRACT_TEMPLATE,
    JUDGE_USER_PROMPT_WITH_SUBGOALS_TEMPLATE,
    clear_goal,
    count_active_delegations,
    draft_contract,
    gather_background_processes,
    goal_kick_prompt,
    judge_goal,
    last_user_message_content,
    last_user_message_from_db,
    load_goal,
    migrate_goal_to_session,
    parse_contract,
    recent_session_evidence,
    save_goal,
)
from hermes_cli.goals.wait_wake import barrier_still, is_parked, list_parked_goals, store_has_parked_goal

__all__ = [
    "BLOCKED_VERDICTS",
    "CONTINUATION_PROMPT_TEMPLATE",
    "CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE",
    "CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE",
    "DEFAULT_JUDGE_TIMEOUT",
    "DEFAULT_MAX_TURNS",
    "DEFAULT_MAX_UNSUPPORTED_COMPLETION_CLAIMS",
    "DRAFT_CONTRACT_SYSTEM_PROMPT",
    "GOAL_ALREADY_SEEN_KICK",
    "JUDGE_USER_PROMPT_TEMPLATE",
    "JUDGE_USER_PROMPT_WITH_CONTRACT_TEMPLATE",
    "JUDGE_USER_PROMPT_WITH_SUBGOALS_TEMPLATE",
    "KANBAN_GOAL_CONTINUATION_TEMPLATE",
    "KANBAN_GOAL_FINALIZE_TEMPLATE",
    "STALLED_PAUSE_PREFIX",
    "GoalContract",
    "GoalGate",
    "GoalManager",
    "GoalState",
    "barrier_still",
    "clear_goal",
    "count_active_delegations",
    "draft_contract",
    "gather_background_processes",
    "goal_kick_prompt",
    "is_parked",
    "judge_goal",
    "judge_on_agent_route",
    "last_user_message_content",
    "last_user_message_from_db",
    "list_parked_goals",
    "load_goal",
    "migrate_goal_to_session",
    "parse_contract",
    "recent_session_evidence",
    "run_gate",
    "run_kanban_goal_loop",
    "save_goal",
    "store_has_parked_goal",
]
