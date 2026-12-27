"""The frame: how rogue-mini makes a change.

Evidence from the engine, three writer turns at most, fixed checks between
them. Every call is one new message; no conversation is kept.

  swebench_pro_run.py   the engine call, the writer call, the edit blocks
  test_check_run.py     the turns and the checks; the benchmark's command
  discovered_tests.py   finding the test command, reading a failed test run
  local.py              the same frame on the user's own repository
"""
