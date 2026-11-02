"""Safe public errors; exception messages never include prompts or tool payloads."""


class AgentError(RuntimeError):
    pass


class AgentBusyError(AgentError):
    """The same session agent is already running or being reset."""


class AgentExecutionError(AgentError):
    def __init__(self, result):
        self.result = result
        super().__init__(f"Agent run ended with status={result.status}; error_type={result.error_type or 'none'}.")


class AgentLimitError(AgentExecutionError):
    pass


class AgentCancelledError(AgentExecutionError):
    pass


class AgentTimeoutError(AgentExecutionError):
    pass
