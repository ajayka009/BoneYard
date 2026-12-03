---
inclusion: always
---

# BONE-YARD testing conventions

## Property-based tests

- Use `hypothesis` (`@given`, `RuleBasedStateMachine`). Do not hand-roll generators or shrinking. Shared strategies live in `boneyard_testkit.strategies`.
- Each design Correctness Property is implemented by exactly one property test. Tag it with a comment in this exact format, placed directly above the test:

  ```python
  # Feature: bone-yard-skeleton, Property 43: Block exclusivity
  ```

- Every property test runs at least 100 generated examples. Stateful tests run at least 100 generated sequences with `stateful_step_count=50`.
- Hypothesis profiles registered in each suite's `conftest.py`: `dev` and `hook` with `max_examples=100`, `ci` with `max_examples=300`, all with `deadline=None` and `print_blob=True`. Do not lower `max_examples` below 100 in a test.
- Reference predicates and reference models (`reference_core.py`, `reference_ptc.py`, `reference_utm.py`, `reference_runner.py`, `reference_streak.py`) are written from the requirements text and import nothing from the code they check.

## App suites run without an LLM or a network

- The App 1 and App 2 suites (`app1-yard-dispatcher/tests/`, `app2-drone-dfr-utm/tests/`) run with no LLM, no network access to an LLM service, no LLM credentials, no physical Unit or Wayside_Node, no MAVLink vehicle, and no MAVLink_Bridge.
- Use `ScriptedChatModel` in place of the LLM, `InMemoryBroker` in place of Mosquitto, and `FakeClock` for time, all from `boneyard_testkit` (`boneyard_testkit.scenario` re-exports them). The Scripted_Fallback_Policy reruns start with no LLM provider configured.
- Never read real credentials or open outbound connections in a test.

## Boundary_Check fixtures are never `.py` files

The Boundary_Check scans every `*.py` module under `/skeleton-core`, `/app1-yard-dispatcher`, and `/app2-drone-dfr-utm`. Fixture code that contains deliberate violations must be stored as string literals inside a test, or as `.pyfixture` files, so the live check does not report it.
