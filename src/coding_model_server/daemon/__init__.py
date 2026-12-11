"""The orchestrator daemon, split by pipeline stage (DEV-1007).

orchestrator_daemon.py is the entry point and main loop: it schedules specs
and hands each one to the stage its status calls for. The stages live here,
layered bottom to top; each module imports only the ones above it in this
list, never one below:

    common             abort and anomaly records, gate prompts, the SIGTERM flag
    core               the plan, the spec's language and outputs, dispose, exceptions
    policy_gate        the spec's tier, and the gate policy's answer to a pending gate
    spend_gate         the spend ceiling's stop between tasks
    budgeting          each role's window and the fit check that picks the agent
    build_feedback     build and test output turned into model feedback
    planning           the planner phase, its gates, and the spec context
    delivery_stage     pushing a completed spec's tested files
    reviewer_stage     the test run, the review call and its gate
    build_check        the pre-gate build check
    code_generation    single-call, manifest and per-file generation
    architect_stage    the design call, the design review and its gate
    synthesis_stage    merging failed attempts when retries run out
    implementer_stage  agent choice, generation, the code-review gate
    execution          the EXECUTING state machine that starts each stage

Two rules keep it that way:

* A call into another module goes through the module (``core._load_plan``),
  so a test patches the defining module and every caller sees the patch.
  Model calls and test runs go through ``_http.call_agent`` and
  ``test_runner.run_tests`` for the same reason.
* The one upward reference is ``core._hooks``, which looks up
  ``synthesis_stage._synthesize_or_fail`` at call time, because dispose (low)
  can end in synthesis (high).
"""
