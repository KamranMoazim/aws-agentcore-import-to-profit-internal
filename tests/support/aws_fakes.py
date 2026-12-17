"""Small stand-ins for the AWS clients the day 13 handlers call (Step Functions, EventBridge).

They record calls and raise the same named exceptions the real clients expose on
`client.exceptions`, so handler code that catches `sfn().exceptions.ExecutionAlreadyExists`
works unchanged.
"""
from __future__ import annotations


class _Err(Exception):
    pass


class _Exceptions:
    class ExecutionAlreadyExists(_Err):
        pass

    class TaskTimedOut(_Err):
        pass

    class InvalidToken(_Err):
        pass


class StepFunctions:
    exceptions = _Exceptions

    def __init__(self, fail_resume: str | None = None):
        self.started: list[dict] = []
        self.successes: list[dict] = []
        self.failures: list[dict] = []
        self.fail_resume = fail_resume          # "TaskTimedOut" or "InvalidToken": the next resume raises

    def start_execution(self, stateMachineArn, name, input):
        if any(s["name"] == name for s in self.started):
            raise self.exceptions.ExecutionAlreadyExists(name)
        self.started.append({"stateMachineArn": stateMachineArn, "name": name, "input": input})
        return {"executionArn": f"{stateMachineArn}:{name}"}

    def _maybe_fail(self):
        if self.fail_resume:
            err, self.fail_resume = self.fail_resume, None
            raise getattr(self.exceptions, err)(err)

    def send_task_success(self, taskToken, output):
        self._maybe_fail()
        self.successes.append({"taskToken": taskToken, "output": output})

    def send_task_failure(self, taskToken, error, cause):
        self._maybe_fail()
        self.failures.append({"taskToken": taskToken, "error": error, "cause": cause})


class Events:
    def __init__(self):
        self.entries: list[dict] = []

    def put_events(self, Entries):
        self.entries.extend(Entries)
        return {"FailedEntryCount": 0, "Entries": [{"EventId": f"e{i}"} for i, _ in enumerate(Entries)]}
