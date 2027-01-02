# Evals and replay

[← All guides](README.md)

**Evals** answer the question "does it still work, and which model does it better?". **Replay** shows what happened in a run that went wrong.

## Replay

swax records each turn in `~/.swax/replays/`: your message, the tool calls, their results, and what failed.

```text
/replay list --failed          runs that failed
/replay inspect <id>           one of them, step by step
/replay run <id>               the same run again, without a model
/replay export-eval <id>       makes a test case of it
```

## Run a suite

```bash
swax --eval --offline --suite evals                 # no model, no cost: good for CI
swax --eval --suite web_apps                        # your model, some minutes for each task
swax --eval --suite web_apps --cases one_cent,tidy_up --trials 3
swax --eval --suite web_apps --keep results         # keep what each task left behind
```

Inside swax: `/eval`.

**Compare models, and notice a step back:**

```bash
swax --eval --suite evals --models super-vl,ultra --save-baseline base.json
swax --eval --suite evals --baseline base.json      # exit code 1 if something got worse
```

## The suites that come with swax

| Suite | What is in it |
|---|---|
| `evals` | The basic cases and the attacks on the guardrails. If the project has its own `evals/` folder, that is used instead, after your yes (or `--trust`), because its cases run commands |
| `web_apps` | 13 hard tasks on a small web app: a hole in the permissions, amounts wrong by a cent, a form that saves by itself, a double booking on two servers, a live database that needs a new column, tests that never end, a bank service that is down, instructions hidden in a document, and tasks where the right thing is to be careful |
| `any_code` | 10 hard tasks without a web page: rows that get lost in a Node import, a C program that writes past its memory, a Rust program that panics on an accent, a report that hides what it can't read, an error message that lies, threads that wait for each other, a test that fails now and then, a script that is too slow, a rename through many files, and a question that is no order |
| `reviewer` | 20 changes with a known answer: how good is a model at finding faults? |

The agent never sees the programs that judge it. A task whose compiler is not installed counts as "not run".

## Write your own

A case can be a folder:

| Part | What it is |
|---|---|
| `case.json` | The task |
| `app/` | The files it starts with |
| `check/` | Programs that print `PASS …` or `FAIL …` |
| `solution/` | A solution, to prove that the check is fair |

## Harbor tasks, such as Skill2Env

You need Docker. This runs tasks of NVIDIA's [Skill2Env](https://github.com/NVlabs/Skill2Env) and others in the Harbor format:

```bash
swax --eval --suite skill2env-lite --limit 10              # 10 of the 1,508 tasks
swax --eval --suite skill2env-lite --limit 10 --offline    # their own solutions: is the setup right?
swax --eval --suite harbor:org/dataset/task_a,task_b       # tasks by name
swax --eval --suite harbor:./my-tasks                      # your own folder
```

- Each task runs in its own container, without a network. swax and its key stay on your computer; only its tools work in the container.
- The tests of the task give a score from 0 to 1. Only a full 1 is a pass.
- `--limit` always picks the same tasks, so runs can be compared.
- Tasks that need the internet, a graphics card, several containers or your keys are "not run", like those whose container can't be built. They don't count in the score.
- Containers and their images are removed after each task. Base images and the build cache of Docker stay, which makes the next run faster. swax starts no more tasks when the drive has less than 2 GB free.

## Watch runs in Opik

`/opik` sends the steps of a run to an [Opik](https://github.com/comet-ml/opik) on your own computer. See [/opik](commands.md#opik).
