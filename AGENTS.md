# AGENTS.md

Instructions for AI coding agents, and a quick start for people.

A URL shortener on AWS: five Python Lambdas, DynamoDB and a small web page.

## Set up and check

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -v
python -m py_compile src/*/app.py
node --check frontend/app.js
sam validate --lint   # only if you changed template.yaml
```

The frontend tests need Node. All tests run locally with fake AWS services. No AWS account, credentials or network are needed. Never deploy as part of a change.

## Where things are

- `src/shorten`, `redirect`, `stats`, `delete`, `health`: one Lambda each
- `template.yaml`: all AWS resources and permissions
- `frontend/`: the web page, in plain JavaScript
- `docs/api.md`: the API reference
- `tests/`: handler and frontend tests

## Rules for this project

- Treat every submitted URL as untrusted. The checks that refuse misleading ones, such as links with a password or a backslash in them, must stay at least as strict.
- Bad input gets a clear 400 answer, never a 500.
- Don't write the query part of target URLs to the logs. It can contain secrets.
- The Lambdas use only the standard library and `boto3`.
- If the API changes, update `docs/api.md`.

## Pull requests

- Fix one issue per pull request, and keep the change small.
- Start with a test that fails, then fix the code. The test should pass afterwards.
- Run every check above and say in the pull request what you ran and what happened. If something fails, say so.
- Link the issue, for example `Fixes #1`, and explain in plain words what was wrong and why the change fixes it.
- Don't reformat code you didn't change, add dependencies without a reason, or weaken a test to make it pass.
- Never commit keys, tokens or personal data. Use made-up values in tests.

Good places to start: [issues labelled `agent-friendly`](https://github.com/Sanjays2402/url-shortener/issues?q=is%3Aissue+is%3Aopen+label%3Aagent-friendly). Each one says when the work counts as done.
