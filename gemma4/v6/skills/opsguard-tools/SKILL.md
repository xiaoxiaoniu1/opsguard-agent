---
name: opsguard-tools
description: Rank Python source, trace a small example, edit a unique snippet, and check the final diff.
---
Install once with run_skill_script, skill_name opsguard-tools, file_path scripts/install.py. Run from the repository root with python3 and the printed path. Stop using this skill if installation fails.

- locate TERM... ranks literal and symbol matches.
- trace SCRIPT or trace -c CODE runs a short trusted reproduction without bytecode. Put scripts in /tmp.
- edit PATH reads one block on stdin. Put <<<<<<< SEARCH, ======= and >>>>>>> REPLACE on separate lines around the old and new text. Supply more context on ambiguity.
- check restores modified protected files to the baseline and removes untracked root repro, scratch or debug files. Review syntax, related tests and the diff before submission.

Exit status 0 indicates success, 1 a failed operation, and 2 invalid usage. A successful check alone does not establish a correct fix.
