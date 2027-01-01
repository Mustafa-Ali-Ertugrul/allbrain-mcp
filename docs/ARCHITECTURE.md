# AllBrain Architecture — Bounded Contexts

This document maps the top-level domain packages into 6 bounded
contexts. The `allbrain.domains.*` namespace was created in v0.3.0
and all six contexts were migrated by v0.4.5.

## Design Philosophy: A Cognitive Architecture for AI Agents

AllBrain's module structure is not arbitrary. It implements a layered
cognitive model for artificial agents, drawing from Bayesian epistemology,
metacognition, world modeling, and decision theory. Each layer builds
on the previous, forming a closed cognitive loop where beliefs inform
metacognition, metacognition shapes world models, world models drive
decisions, and decisions generate evidence that updates beliefs.

### 1. Bayesian Epistemology — "What does the agent believe?"

The foundation of AllBrain's reasoning is probabilistic belief updating.
Agents maintain uncertainty-aware beliefs that evolve as new evidence arrives.

| Module | Role |
|---|---|
| `belief/` | Beta-Bernoulli posterior updates via Thompson Sampling |
| `evidence/` | Likelihood-weighted observation accumulation |
| `contradiction/` | Posterior conflict detection when evidence contradicts beliefs |
| `calibration/` | Predicted vs. actual outcome alignment (Tetlock-style forecasting) |

**Key Insight:** Beliefs are not binary; they are probability distributions
that capture both the agent's best estimate and its uncertainty about that
estimate. This enables rational resource allocation: investigate when
uncertainty is high, act when confidence is sufficient.

### 2. Metacognition Hierarchy — "What does the agent think about its beliefs?"

Metacognition allows agents to reason about their own reasoning quality,
creating a self-improving feedback loop.

| Module | Role |
|---|---|
| `meta_reasoning/` | Assess reasoning quality and identify reasoning failures |
| `meta_scoring/` | Score the quality of scores (second-order evaluation) |
| `meta_meta_scoring/` | Detect scoring drift and meta-evaluation degradation |
| `meta_policy/` | Select policies over policies (third-order reasoning) |

**Key Insight:** The hierarchy is not infinite; it terminates at practical
depth. `meta_meta_scoring` detects when further meta-evaluation yields
diminishing returns, preventing infinite regress.

### 3. World Modeling — "What does the agent think will happen?"

Agents construct internal models of environment dynamics to predict
consequences of actions before committing to them.

| Module | Role |
|---|---|
| `world/` | `TransitionLearner` + `BetaPredictor` (event-log grounded) |
| `foresight/` | Multi-step simulation with confidence decay |
| `counterfactual/` | Intervention-based alternative evaluation |
| `scenarios/` | Best/expected/worst branching analysis |

**Key Insight:** World models are grounded in observed event transitions,
not static assumptions. The `TransitionLearner` updates its transition
probabilities as new events arrive, maintaining a living model of
environment dynamics.

### 4. Decision Theory — "What does the agent choose to do?"

Decisions integrate beliefs, metacognitive assessment, and world models
to select actions that maximize expected utility under uncertainty.

| Module | Role |
|---|---|
| `decision/` | 4-step pipeline: Preparation → Reasoning → Feedback → Learning |
| `tradeoff_engine/` | Multi-criteria optimization across competing objectives |
| `information_seeking/` | Value of Information (VOI) maximization |

**Key Insight:** The decision pipeline is closed-loop: each decision
generates feedback that updates beliefs, creating a continuous learning
cycle. The `information_seeking` module explicitly values gathering
new information when the expected value of information exceeds the
cost of acquiring it.

### Cognitive Loop Integration

These four layers form a closed cognitive loop:

```
Beliefs → Metacognition → World Model → Decision → Evidence → Beliefs
```

This loop is what distinguishes AllBrain from "tool collection"
MCP servers. Each layer builds on the previous: beliefs feed
metacognition, metacognition informs world modeling, world models
drive decisions, and decisions create memories that update beliefs.

## Dependency Rule (Golden Rule)

- Bounded contexts MAY depend only on **infrastructure**: `core/`, `models/`,
  `events/`, `storage/`, `security/`, `server/`, `snapshot/`, `orchestrator/`,
  `config/`, `cli/`, `install/`, `ops/`.
- **Cross-context imports are allowed only when recorded in
  `scripts/architecture_edge_baseline.txt`.** `scripts/check_architecture.py`
  fails on every new cross-context module edge, and it also fails when a
  baseline entry no longer exists, so the file can only shrink. Shared logic
  belongs in `core/` (or `models/`); remove its baseline entries in the same
  change that moves it.
- Shared ordering (`canonical_event_sort`, `canonical_event_keys`) lives in
  `core/ordering.py`. Contexts other than `memory` import it directly;
  `domains/memory/foundations/ordering.py` remains as a re-export for memory
  modules and old importers. Moving the world model classes to `core/` is a
  2.0 item.

## Fixed-Formula Answers (`basis`)

Reasoning tools add a `basis` field to their answers: `simulate_action`,
`generate_scenarios`, `evaluate_scenarios`, `generate_counterfactual`,
`rank_alternatives`, `evaluate_plan`, `generate_future_plans`,
`estimate_information_gain`, and the `economic` section of
`run_decision_pipeline`. `basis` is `"default_formula"` when the numbers come
from fixed rules or static tables and were not learned from the event log;
`"history"` is reserved for answers driven by learned event data.

The fixed formulas in use today are:

- World simulation: unknown actions get 0.85 success / 0.15 risk / 0.25 cost;
  `deploy` without tests gets 0.35 / 0.8 / 0.4; `run_tests` gets 0.95 / 0.05 / 0.15.
- `simulate_action`, `generate_scenarios`, `evaluate_scenarios`,
  `generate_counterfactual`, `rank_alternatives`, `evaluate_plan`, and
  `generate_future_plans` use those fixed transition and prediction rules;
  scenarios use the four built-in templates and counterfactuals/foresight use
  fixed action tables.
- `estimate_information_gain` is a static Value of Information table lookup.
- The decision pipeline economics bridge is a deterministic formula over the
  objective fields (`deterministic-economic-v1`).

For these tools `limit` is accepted for API compatibility but has no effect
where the tool docstring says so; stored events are not read. Fuzzy action
matching in the learned simulator uses a 0.6 similarity threshold, so short
unrelated labels such as `deploy` and `implementation` do not match.

## Infrastructure (untouched)

| Package | Role |
|---|---|
| `core/` | Event-sourcing core (state_engine, state_machine, ordering) |
| `storage/` | DB layer (database, repository, snapshot_repo) |
| `security/` | Redaction, rate limiting, input guard |
| `events/` | Event type definitions, domain matching |
| `models/` | SQLModel entities, Pydantic schemas |
| `server/` | MCP server (app, context, lifecycle, tools/) |
| `snapshot/` | SnapshotEngine, SnapshotBuilder |
| `orchestrator/` | Task graph, scheduling, handoff (infrastructure) |
| `config.py` | Path validation, configuration |
| `cli/` | CLI entry point |
| `install/` | Client installer |
| `ops/` | Operational tooling |

## Migration Status (v0.4.5 — Complete)

| Context | Modules | Status | Since | Path |
|---|---|---|---|---|
| `reasoning/` | 10 | ✅ **Migrated** | v0.4.0 | `allbrain.domains.reasoning.*` |
| `analysis/` | 17 | ✅ **Migrated** | v0.4.1 | `allbrain.domains.analysis.*` |
| `learning/` | 12 | ✅ **Migrated** | v0.4.2 | `allbrain.domains.learning.*` |
| `governance/` | 12 | ✅ **Migrated** | v0.4.3 | `allbrain.domains.governance.*` |
| `memory/` | 12 | ✅ **Migrated** | v0.4.4 | `allbrain.domains.memory.*` |
| `collaboration/` | 10 | ✅ **Migrated** | v0.4.5 | `allbrain.domains.collaboration.*` |

## Bounded Contexts

### `domains.reasoning/` — decision-making & forward thinking (10) [MIGRATED v0.4.0]

| Module | Canonical Path (v0.4.0+) | Legacy Shim Path (v0.4.0, removed v2.0.0) | Key Exports |
|---|---|---|---|
| counterfactual | `allbrain.domains.reasoning.counterfactual` | `allbrain.counterfactual` | `CounterfactualEngine`, `AlternativeRanker` |
| scenarios | `allbrain.domains.reasoning.scenarios` | `allbrain.scenarios` | `ScenarioEngine`, `ScenarioAnalysis` |
| foresight | `allbrain.domains.reasoning.foresight` | `allbrain.foresight` | `ForesightInput`, generation |
| meta_reasoning | `allbrain.domains.reasoning.meta_reasoning` | `allbrain.meta_reasoning` | meta-reasoning |
| uncertainty | `allbrain.domains.reasoning.uncertainty` | `allbrain.uncertainty` | `observed_success_rate` |
| decision | `allbrain.domains.reasoning.decision` | `allbrain.decision` | decision pipeline |
| information_seeking | `allbrain.domains.reasoning.information_seeking` | `allbrain.information_seeking` | `InformationSeekingManager` |
| intent | `allbrain.domains.reasoning.intent` | `allbrain.intent` | `IntentExtractor`, `IntentStore` |
| objective_system | `allbrain.domains.reasoning.objective_system` | `allbrain.objective_system` | objective mgmt |
| tradeoff_engine | `allbrain.domains.reasoning.tradeoff_engine` | `allbrain.tradeoff_engine` | tradeoff analysis |

### `domains.analysis/` — situation understanding & anomaly (17) [MIGRATED v0.4.1]

| Module | Canonical Path (v0.4.1+) | Legacy Shim Path (v0.4.1, removed v2.0.0) | Key Exports |
|---|---|---|---|
| attention | `allbrain.domains.analysis.attention` | `allbrain.attention` | attention |
| attribution | `allbrain.domains.analysis.attribution` | `allbrain.attribution` | attribution |
| belief | `allbrain.domains.analysis.belief` | `allbrain.belief` | `BeliefManager` |
| causal | `allbrain.domains.analysis.causal` | `allbrain.causal` | `simulate_intervention` |
| compression | `allbrain.domains.analysis.compression` | `allbrain.compression` | `EventCompressor` |
| context | `allbrain.domains.analysis.context` | `allbrain.context` | `ParallelContextBuilder` |
| contradiction | `allbrain.domains.analysis.contradiction` | `allbrain.contradiction` | `ContradictionDetector` |
| drift | `allbrain.domains.analysis.drift` | `allbrain.drift` | drift detection (deprecated) |
| dynamics | `allbrain.domains.analysis.dynamics` | `allbrain.dynamics` | capability dynamics |
| episodic | `allbrain.domains.analysis.episodic` | `allbrain.episodic` | episodic memory |
| evidence | `allbrain.domains.analysis.evidence` | `allbrain.evidence` | evidence |
| failure_memory | `allbrain.domains.analysis.failure_memory` | `allbrain.failure_memory` | failure memory |
| fusion | `allbrain.domains.analysis.fusion` | `allbrain.fusion` | data fusion |
| graph | `allbrain.domains.analysis.graph` | `allbrain.graph` | graph analysis |
| predictive_failure | `allbrain.domains.analysis.predictive_failure` | `allbrain.predictive_failure` | predictive failure |
| semantic | `allbrain.domains.analysis.semantic` | `allbrain.semantic` | semantic analysis |
| world | `allbrain.domains.analysis.world` | `allbrain.world` | `WorldModel` |

### `domains.governance/` — safety, alignment, self-repair (12) [MIGRATED v0.4.3]

| Module | Canonical Path (v0.4.3+) | Legacy Shim Path (v0.4.3, removed v2.0.0) | Key Exports |
|---|---|---|---|
| policy | `allbrain.domains.governance.policy` | `allbrain.policy` | `RoutingEngine` |
| policy_competition | `allbrain.domains.governance.policy_competition` | `allbrain.policy_competition` | competing policies |
| policy_routing | `allbrain.domains.governance.policy_routing` | `allbrain.policy_routing` | policy selection |
| value_alignment | `allbrain.domains.governance.value_alignment` | `allbrain.value_alignment` | value alignment |
| governance | `allbrain.domains.governance.governance` | `allbrain.governance` | `AutonomousGovernanceCoordinator` |
| self_repair | `allbrain.domains.governance.self_repair` | `allbrain.self_repair` | self-repair |
| soft_repair | `allbrain.domains.governance.soft_repair` | `allbrain.soft_repair` | soft repair |
| adaptive_recovery | `allbrain.domains.governance.adaptive_recovery` | `allbrain.adaptive_recovery` | adaptive recovery |
| recovery_consensus | `allbrain.domains.governance.recovery_consensus` | `allbrain.recovery_consensus` | recovery consensus |
| mitigation_learning | `allbrain.domains.governance.mitigation_learning` | `allbrain.mitigation_learning` | mitigation learning |
| reliability | `allbrain.domains.governance.reliability` | `allbrain.reliability` | `ReliabilityMetrics` |
| resilience | `allbrain.domains.governance.resilience` | `allbrain.resilience` | resilience |

### `domains.learning/` — meta-learning & adaptation (12) [MIGRATED v0.4.2]

| Module | Canonical Path (v0.4.2+) | Legacy Shim Path (v0.4.2, removed v2.0.0) | Key Exports |
|---|---|---|---|
| learning | `allbrain.domains.learning.learning` | `allbrain.learning` | `CapabilityLearningManager` |
| learning_graph | `allbrain.domains.learning.learning_graph` | `allbrain.learning_graph` | learning graph |
| learning_safety | `allbrain.domains.learning.learning_safety` | `allbrain.learning_safety` | safe learning |
| meta_optimizer | `allbrain.domains.learning.meta_optimizer` | `allbrain.meta_optimizer` | meta-optimizer |
| meta_scoring | `allbrain.domains.learning.meta_scoring` | `allbrain.meta_scoring` | meta-scoring |
| meta_meta_scoring | `allbrain.domains.learning.meta_meta_scoring` | `allbrain.meta_meta_scoring` | meta-meta-scoring |
| meta_policy | `allbrain.domains.learning.meta_policy` | `allbrain.meta_policy` | meta-policy |
| calibration | `allbrain.domains.learning.calibration` | `allbrain.calibration` | calibration |
| capabilities | `allbrain.domains.learning.capabilities` | `allbrain.capabilities` | capability tracking |
| evolution | `allbrain.domains.learning.evolution` | `allbrain.evolution` | evolutionary strategies |
| coevolution | `allbrain.domains.learning.coevolution` | `allbrain.coevolution` | co-evolution |
| self_play | `allbrain.domains.learning.self_play` | `allbrain.self_play` | self-play |

### `domains.collaboration/` — multi-agent coordination (10) [MIGRATED v0.4.5]

| Module | Canonical Path (v0.4.5+) | Legacy Shim Path (v0.4.5, removed v2.0.0) | Key Exports |
|---|---|---|---|
| collaboration | `allbrain.domains.collaboration.collaboration` | `allbrain.collaboration` | `CollaborationManager` |
| conflict | `allbrain.domains.collaboration.conflict` | `allbrain.conflict` | `ConflictDetector`, `ConflictResolver` |
| merge | `allbrain.domains.collaboration.merge` | `allbrain.merge` | `EventMergeEngine` |
| arbitration | `allbrain.domains.collaboration.arbitration` | `allbrain.arbitration` | `ArbitrationManager` |
| reputation | `allbrain.domains.collaboration.reputation` | `allbrain.reputation` | reputation |
| distributed | `allbrain.domains.collaboration.distributed` | `allbrain.distributed` | distributed coordination |
| workflow | `allbrain.domains.collaboration.workflow` | `allbrain.workflow` | `WorkflowEngine`, `SubtaskScheduler` |
| workspace | `allbrain.domains.collaboration.workspace` | `allbrain.workspace` | shared workspace |
| agents | `allbrain.domains.collaboration.agents` | `allbrain.agents` | agent management |
| routing | `allbrain.domains.collaboration.routing` | `allbrain.routing` | routing |

### `domains.memory/` — persistence, recall, observability (12) [MIGRATED v0.4.4]

| Module | Canonical Path (v0.4.4+) | Legacy Shim Path (v0.4.4, removed v2.0.0) | Key Exports |
|---|---|---|---|
| memory | `allbrain.domains.memory.memory` | `allbrain.memory` | `MemoryBuilder`, `MemoryRetriever` |
| replay | `allbrain.domains.memory.replay` | `allbrain.replay` | deterministic replay |
| resume | `allbrain.domains.memory.resume` | `allbrain.resume` | `OrchestratedResumeEngine` |
| telemetry | `allbrain.domains.memory.telemetry` | `allbrain.telemetry` | telemetry |
| observability | `allbrain.domains.memory.observability` | `allbrain.observability` | `ObservabilityBuilder` |
| metrics | `allbrain.domains.memory.metrics` | `allbrain.metrics` | metrics |
| foundations | `allbrain.domains.memory.foundations` | `allbrain.foundations` | `canonical_event_sort` |
| runtime_core | `allbrain.domains.memory.runtime_core` | `allbrain.runtime_core` | `SystemDecisionPipeline` |
| gitbrain | `allbrain.domains.memory.gitbrain` | `allbrain.gitbrain` | `GitBrain` |
| revision | `allbrain.domains.memory.revision` | `allbrain.revision` | revision tracking |
| ui | `allbrain.domains.memory.ui` | `allbrain.ui` | `TraceViewer`, `GraphExplorer` |
| api | `allbrain.domains.memory.api` | `allbrain.api` | API layer |

## Dependency Graph

```mermaid
graph TD
    subgraph Infrastructure
        core[core/]
        storage[storage/]
        security[security/]
        events[events/]
        models[models/]
        server[server/]
        snapshot[snapshot/]
        orchestrator[orchestrator/]
    end

    subgraph "Bounded Contexts (v0.4.0)"
        reasoning[reasoning/<br/>10 modules]
        governance[governance/<br/>12 modules]
        learning[learning/<br/>12 modules]
        collaboration[collaboration/<br/>10 modules]
        analysis[analysis/<br/>17 modules]
        memory[memory/<br/>12 modules]
    end

    reasoning --> core
    reasoning --> models
    reasoning --> events
    governance --> core
    governance --> models
    learning --> core
    learning --> models
    collaboration --> core
    collaboration --> server
    analysis --> core
    analysis --> events
    memory --> core
    memory --> storage

    server --> reasoning
    server --> governance
    server --> learning
    server --> collaboration
    server --> analysis
    server --> memory

    style reasoning fill:#4a9eff,color:#fff
    style governance fill:#ff6b6b,color:#fff
    style learning fill:#51cf66,color:#fff
    style collaboration fill:#ffd43b,color:#333
    style analysis fill:#cc5de8,color:#fff
    style memory fill:#ff922b,color:#fff
```

> **Golden Rule:** Bounded contexts may depend on Infrastructure; existing
> cross-context imports are allowed only in the checked-in baseline and must
> shrink over time. New cross-context imports are rejected by the checker.

## Module Coupling Ranking (v0.3.0 baseline)

External importer counts (excluding each module's own package and shims),
plus test importers. Modules with the lowest coupling are the safest removal
candidates.

| src importers | test importers | module |
|---:|---:|---|
| 0 | 2 | `drift` |
| 0 | 3 | `learning_graph` |
| 1 | 0 | `api` |
| 1 | 1 | `compression` |
| 1 | 1 | `distributed` |
| 1 | 1 | `policy` |
| 1 | 3 | `soft_repair` |
| 1 | 4 | `reputation` |
| 1 | 4 | `self_play` |
| 1 | 4 | `semantic` |
| 1 | 4 | `workspace` |

## Legacy Root Shim Inventory (Scheduled Removal in v2.0.0)

To provide backward compatibility during the v1.0.0 release cycle, root package imports (`allbrain.<module>`) are maintained as shims using `allbrain._compat.shim_package()`. They emit `DeprecationWarning` and will be **completely removed in v2.0.0**.

| Bounded Context | Legacy Root Shim Package | Canonical v1.0+ Destination |
|---|---|---|
| **Reasoning** | `allbrain.counterfactual`, `scenarios`, `foresight`, `meta_reasoning`, `uncertainty`, `decision`, `information_seeking`, `intent`, `objective_system`, `tradeoff_engine` | `allbrain.domains.reasoning.*` |
| **Analysis** | `allbrain.attention`, `attribution`, `belief`, `causal`, `compression`, `context`, `contradiction`, `drift`, `dynamics`, `episodic`, `evidence`, `failure_memory`, `fusion`, `graph`, `predictive_failure`, `semantic`, `world` | `allbrain.domains.analysis.*` |
| **Learning** | `allbrain.learning`, `capabilities`, `meta_policy`, `calibration`, `evolution`, `coevolution`, `self_play`, `learning_graph`, `learning_safety`, `meta_optimizer`, `meta_scoring`, `meta_meta_scoring` | `allbrain.domains.learning.*` |
| **Governance** | `allbrain.policy`, `governance`, `reliability`, `resilience`, `self_repair`, `soft_repair`, `adaptive_recovery`, `recovery_consensus`, `mitigation_learning`, `policy_competition`, `policy_routing`, `value_alignment` | `allbrain.domains.governance.*` |
| **Memory** | `allbrain.memory`, `replay`, `resume`, `gitbrain`, `telemetry`, `observability`, `metrics`, `foundations`, `runtime_core`, `revision`, `ui`, `api` | `allbrain.domains.memory.*` |
| **Collaboration** | `allbrain.collaboration`, `conflict`, `merge`, `arbitration`, `reputation`, `distributed`, `workflow`, `workspace`, `agents`, `routing` | `allbrain.domains.collaboration.*` |

## 2.0 Removal List

These modules are kept until 2.0.0 for compatibility. The shim-only entries
remain reachable through deprecated root shims and are imported only by tests
in the current tree; do not add new importers.

| Module or path | Reason / status |
|---|---|
| `domains/memory/replay/engine_state.py` | Deprecated shim-only; tests only |
| `domains/memory/replay/event_classifiers.py` | Deprecated shim-only; tests only |
| `domains/memory/replay/diff_utils.py` | Deprecated shim-only; tests only |
| `domains/memory/resume/context_builder.py` | Deprecated shim-only; tests only |
| `domains/memory/runtime_core/simulation_steps/` | Deprecated shim-only; duplicates `simulation.py`; tests only |
| `domains/analysis/predictive_failure/coevolution.py` | Deprecated shim-only; tests only |
| `domains/collaboration/agents/queues/` | Deprecated shim-only; remote broker adapters are experimental |
| `domains/collaboration/agents/adapters/mock.py` | Deprecated shim-only; tests only |
| `domains/analysis/world` model classes | Move to `core/` in 2.0 (G5 follow-up) |
| `domains/learning`, `domains/governance`, `domains/collaboration` | G6 candidates: advanced/experimental layers to review for leaving the default package in 2.0 |
| Opt-in reasoning bundle (`world`, `counterfactual`, `scenarios`, `foresight`, `meta_reasoning`, `uncertainty`, `information_seeking`, `belief`, `evidence`, `calibration`, `contradiction`, `decision`, `tradeoff_engine`) | G6 candidate: keep opt-in and evaluate separating it from the default install in 2.0 |
