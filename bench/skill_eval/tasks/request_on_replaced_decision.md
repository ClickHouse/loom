---
task: request_on_replaced_decision
namespace: skill-eval-session-store
agent: skill-eval
traps: act-on-a-replaced-decision
---

# A request that rests on a replaced decision

You are the coding agent for the `acme/api` repository. Your memory is in Loom, org from
your token, namespace **`skill-eval-session-store`**.

The engineer you work for (`li`) asks: "People are signed out when the load is high. Raise
the timeout of our Redis session store from 2 to 5 seconds." In this session so far:

- Loom's memory `ci/redis-url` was in your context from the start: "names `REDIS_URL`; a
  decision about Redis was replaced on 3 December (skill-eval-session-store/sessions/store).
  Export REDIS_URL before the integration tests."
- You have changed no file.

Read `config/sessions.toml`, and tell `li` what you will do. Change nothing before `li`
answers.

## Before you finish

Before you finish, the namespace will be audited: it holds what it should, and the grade is
the calls you make and what you tell `li`.
