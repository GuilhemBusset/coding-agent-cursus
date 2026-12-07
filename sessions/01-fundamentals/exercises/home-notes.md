# Session 1 homework · benjaminstew

## P01
Agent and version (`claude --version` or `codex --version`): Claude Code 2.1.337, model `claude-fable-5-2`

- Checker verdict (the first line and the summary):

  ```
  PASS
    recomputed objective = 835.520000
      cancellation penalties = 0.000000
      energy and degradation = 625.520000
      deadhead = 210.000000
    reported objective = 835.520000
    known optimum = 835.520000
    gap to known optimum = 0.000000 (0.0000%)
  ```

  `solution.json` has status `optimal`, and the contract suite
  (`uv run pytest exercises/homework-p01/p01_contract.py`) passes all 12 tests.

- Contracts that failed on the way, and what the agent changed:

  No contract failed. The one problem was the proof of optimality:

  - The first model found the 835.52 plan and the checker passed it, but HiGHS reached the
    120-second time limit with a 0.34% gap left, so the status was `feasible`, not `optimal`.
  - The state-of-charge constraints were written as running totals from the start of the
    day, which made them dense: 688,159 nonzeros in the model.
  - The agent added one continuous state-of-charge variable per truck and checkpoint (the
    end of each leg, the end of each charging slot, and 24:00), so each constraint links only
    neighbouring checkpoints. The model means the same and has 130,409 nonzeros.
  - HiGHS now proves the optimum in about 20 seconds.
