from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from difflib import SequenceMatcher
from typing import Any

from allbrain.domains.analysis.world.models import WorldState

MIN_SAMPLES = 3
SIMILARITY_THRESHOLD = 0.3


def _state_signature(environment_state: dict[str, str]) -> str:
    """Deterministic hash of environment_state for transition pattern matching.

    Only hashes environment_state (not resources or system_state) because
    environment_state captures the domain-relevant conditions (tests passed,
    deployment running, etc.) while resources are hard preconditions and
    system_state is runtime-dependent noise.
    """
    canonical = json.dumps(environment_state, sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def _infer_action(obs_env: dict[str, str], next_env: dict[str, str]) -> str:
    """Infer the action from the environment_state diff between observation and next_state.

    This is a heuristic for event logs that don't store the action directly.
    It mirrors the hardcoded _ACTION_ENV mapping in StateTransitionBridge.
    Checks for key presence rather than specific values — e.g. any change to
    the ``tests`` key (passed OR failed) is inferred as ``run_tests``.
    """
    changed: dict[str, str] = {}
    for k, v in next_env.items():
        if obs_env.get(k) != v:
            changed[k] = v

    if "deployment" in changed:
        value = changed["deployment"]
        if value == "rolled_back":
            return "rollback"
        if value == "scaled":
            return "scale"
        return "deploy"
    if "tests" in changed:
        return "run_tests"
    return "unknown"


class TransitionLearner:
    """Learns transition patterns from the event log.

    Scans WORLD_STATE_OBSERVED → WORLD_SIMULATION_RUN pairs (linked via
    caused_by) and builds a frequency table of (state, action) → next_state
    transitions.  The action is inferred from the environment_state diff
    between observation and simulation next_state.
    """

    def __init__(self) -> None:
        # (state_sig, action) → {next_state_sig: count}
        self._transitions: dict[tuple[str, str], dict[str, int]] = defaultdict(lambda: defaultdict(int))
        # action → total count
        self._action_counts: dict[str, int] = defaultdict(int)
        # state_sig → representative environment_state dict
        self._state_samples: dict[str, dict[str, str]] = {}
        # next_state_sig → representative environment_state dict
        self._next_state_samples: dict[str, dict[str, str]] = {}
        # all known actions seen during learning
        self._known_actions: set[str] = set()

    # ------------------------------------------------------------------
    # Learning
    # ------------------------------------------------------------------

    def _record_transition(
        self,
        obs_env: dict[str, str],
        next_env: dict[str, str],
        action: str | None = None,
    ) -> None:
        resolved_action = action or _infer_action(obs_env, next_env)
        state_sig = _state_signature(obs_env)
        next_sig = _state_signature(next_env)

        self._transitions[(state_sig, resolved_action)][next_sig] += 1
        self._action_counts[resolved_action] += 1
        self._known_actions.add(resolved_action)

        if state_sig not in self._state_samples:
            self._state_samples[state_sig] = dict(obs_env)
        if next_sig not in self._next_state_samples:
            self._next_state_samples[next_sig] = dict(next_env)

    @staticmethod
    def _is_verified_simulation(payload: dict[str, Any]) -> bool:
        return any(
            key in payload for key in ("actual_success", "observed_outcome", "actual_outcome", "observed_next_state")
        )

    def _learn_from_outcome_event(
        self,
        event: Any,
        last_obs_env: dict[str, str] | None,
        task_actions: dict[str, str],
        run_actions: dict[str, str],
        run_sims: dict[str, tuple[dict[str, str], dict[str, str], str | None]],
    ) -> bool:
        etype = str(getattr(event, "type", ""))
        payload = getattr(event, "payload", None)
        if not isinstance(payload, dict):
            return False
        if etype == "runtime_feedback_recorded":
            return self._learn_from_feedback_payload(payload, last_obs_env, run_actions, run_sims)
        self._record_env_pair_from_payload(payload, last_obs_env, task_actions, run_actions)
        return True

    def _learn_from_feedback_payload(
        self,
        payload: dict[str, Any],
        last_obs_env: dict[str, str] | None,
        run_actions: dict[str, str],
        run_sims: dict[str, tuple[dict[str, str], dict[str, str], str | None]],
    ) -> bool:
        if payload.get("status") == "planned":
            return False
        run_id = str(payload.get("run_id") or "")
        if payload.get("actual_success") is True and run_id in run_sims:
            obs_env, next_env, sim_action = run_sims[run_id]
            action = payload.get("action") or sim_action or run_actions.get(run_id)
            self._record_transition(obs_env, next_env, str(action) if action else None)
            return True
        self._record_env_pair_from_payload(payload, last_obs_env, {}, run_actions)
        return True

    def _record_env_pair_from_payload(
        self,
        payload: dict[str, Any],
        last_obs_env: dict[str, str] | None,
        task_actions: dict[str, str],
        run_actions: dict[str, str],
    ) -> None:
        obs_env = payload.get("before_environment_state") or last_obs_env
        next_state = payload.get("next_state")
        next_env = (
            next_state.get("environment_state") if isinstance(next_state, dict) else payload.get("environment_state")
        )
        if not isinstance(obs_env, dict) or not isinstance(next_env, dict):
            return
        task_id = str(payload.get("task_id") or "")
        run_id = str(payload.get("run_id") or "")
        action = payload.get("action") or payload.get("kind") or task_actions.get(task_id) or run_actions.get(run_id)
        self._record_transition(obs_env, next_env, str(action) if action else None)

    def _learn_from_simulation(self, sim: Any, event_index: dict[str, Any]) -> None:
        payload = getattr(sim, "payload", None)
        if not isinstance(payload, dict):
            return
        if payload.get("actual_success") is False or payload.get("observed_outcome") is False:
            return
        caused_by = getattr(sim, "caused_by", None)
        if not caused_by or caused_by not in event_index:
            return
        obs = event_index[caused_by]
        obs_payload = getattr(obs, "payload", None)
        if not isinstance(obs_payload, dict):
            return
        obs_env = obs_payload.get("environment_state")
        if not isinstance(obs_env, dict):
            return
        next_state = payload.get("observed_next_state") or payload.get("next_state")
        if not isinstance(next_state, dict):
            return
        next_env = next_state.get("environment_state")
        if not isinstance(next_env, dict):
            return
        self._record_transition(obs_env, next_env, payload.get("action"))

    def learn(self, events: list[Any]) -> None:
        """Extract transition patterns from the event log.

        Prioritizes real outcome events (RUNTIME_FEEDBACK_RECORDED, TASK_COMPLETED,
        TASK_FAILED) and explicitly verified simulations over synthetic
        WORLD_SIMULATION_RUN pseudo-outcomes. Falls back to WORLD_SIMULATION_RUN
        only when standalone simulation events are provided without live pipeline
        or outcome context.
        """
        event_index, task_actions, run_actions, run_sims, simulations, verified_sims, outcomes, has_live = (
            self._index_events(events)
        )
        last_obs_env: dict[str, str] | None = None
        has_real_outcome = False
        for event in events:
            etype = str(getattr(event, "type", ""))
            payload = getattr(event, "payload", None)
            if etype == "world_state_observed" and isinstance(payload, dict):
                env = payload.get("environment_state")
                if isinstance(env, dict):
                    last_obs_env = env
            elif etype in {
                "runtime_feedback_recorded",
                "task_completed",
                "task_failed",
            } and self._learn_from_outcome_event(event, last_obs_env, task_actions, run_actions, run_sims):
                has_real_outcome = True

        for sim in verified_sims:
            self._learn_from_simulation(sim, event_index)

        if has_real_outcome or verified_sims or outcomes or has_live:
            return

        for sim in simulations:
            self._learn_from_simulation(sim, event_index)

    def _index_events(
        self, events: list[Any]
    ) -> tuple[
        dict[str, Any],
        dict[str, str],
        dict[str, str],
        dict[str, tuple[dict[str, str], dict[str, str], str | None]],
        list[Any],
        list[Any],
        list[Any],
        bool,
    ]:
        event_index: dict[str, Any] = {}
        task_actions: dict[str, str] = {}
        run_actions: dict[str, str] = {}
        run_sims: dict[str, tuple[dict[str, str], dict[str, str], str | None]] = {}
        simulations: list[Any] = []
        verified_sims: list[Any] = []
        outcomes: list[Any] = []
        has_live = False

        for event in events:
            eid = getattr(event, "id", None)
            etype = str(getattr(event, "type", ""))
            payload = getattr(event, "payload", None)
            if eid:
                event_index[eid] = event
            if etype in {"pipeline_run_started", "pipeline_run_completed", "tool_call"}:
                has_live = True
            if not isinstance(payload, dict):
                continue
            self._index_event_payload(
                event,
                etype,
                payload,
                event_index,
                task_actions,
                run_actions,
                run_sims,
                simulations,
                verified_sims,
                outcomes,
            )
        return event_index, task_actions, run_actions, run_sims, simulations, verified_sims, outcomes, has_live

    def _index_event_payload(
        self,
        event: Any,
        etype: str,
        payload: dict[str, Any],
        event_index: dict[str, Any],
        task_actions: dict[str, str],
        run_actions: dict[str, str],
        run_sims: dict[str, tuple[dict[str, str], dict[str, str], str | None]],
        simulations: list[Any],
        verified_sims: list[Any],
        outcomes: list[Any],
    ) -> None:
        if etype == "task_created":
            tid, kind = payload.get("task_id"), payload.get("kind")
            if isinstance(tid, str) and isinstance(kind, str):
                task_actions[tid] = kind
        elif etype == "objective_received":
            obj = payload.get("objective")
            rid = payload.get("run_id")
            if isinstance(obj, dict) and isinstance(rid, str):
                action = obj.get("action") or obj.get("kind")
                if isinstance(action, str):
                    run_actions[rid] = action
        elif (
            etype in {"task_completed", "task_failed"}
            or etype == "runtime_feedback_recorded"
            and payload.get("status") != "planned"
        ):
            outcomes.append(event)
        elif etype == "world_simulation_run":
            if self._is_verified_simulation(payload):
                verified_sims.append(event)
            else:
                simulations.append(event)
            self._capture_run_sim(event, payload, event_index, run_sims)

    @staticmethod
    def _capture_run_sim(
        sim: Any,
        payload: dict[str, Any],
        event_index: dict[str, Any],
        run_sims: dict[str, tuple[dict[str, str], dict[str, str], str | None]],
    ) -> None:
        rid = payload.get("run_id")
        caused_by = getattr(sim, "caused_by", None)
        obs = event_index.get(caused_by) if caused_by else None
        obs_payload = getattr(obs, "payload", None) if obs else None
        next_state = payload.get("next_state")
        if isinstance(rid, str) and isinstance(obs_payload, dict) and isinstance(next_state, dict):
            obs_env = obs_payload.get("environment_state")
            next_env = next_state.get("environment_state")
            if isinstance(obs_env, dict) and isinstance(next_env, dict):
                run_sims[rid] = (obs_env, next_env, payload.get("action"))

    # ------------------------------------------------------------------
    # Querying
    # ------------------------------------------------------------------

    def predict_distribution(self, state: WorldState, action: str) -> list[tuple[dict[str, str], float]]:
        """Return the probability distribution over next environment_states.

        Each entry is (environment_state_dict, probability).
        Returns an empty list when fewer than MIN_SAMPLES transitions exist
        for the given (state, action) pair.
        """
        state_sig = _state_signature(state.environment_state)
        key = (state_sig, action)
        transitions = self._transitions.get(key)
        if not transitions:
            return []

        total = sum(transitions.values())
        if total < MIN_SAMPLES:
            return []

        result: list[tuple[dict[str, str], float]] = []
        for next_sig, count in transitions.items():
            env = self._next_state_samples.get(next_sig)
            if env is not None:
                result.append((dict(env), count / total))
        return result

    def find_similar_action(self, action: str) -> str | None:
        """Find the most similar known action using Gestalt pattern matching.

        Returns None if no action exceeds SIMILARITY_THRESHOLD.
        """
        best_action: str | None = None
        best_score = 0.0
        for known in self._known_actions:
            score = SequenceMatcher(None, action, known).ratio()
            if score > best_score and score >= SIMILARITY_THRESHOLD:
                best_score = score
                best_action = known
        return best_action

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def known_actions(self) -> set[str]:
        return set(self._known_actions)

    @property
    def total_transitions(self) -> int:
        return sum(sum(d.values()) for d in self._transitions.values())

    @property
    def state_count(self) -> int:
        return len(self._state_samples)
