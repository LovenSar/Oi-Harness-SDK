import pytest

from adapters.harnessbench.tools import run_python
from oi_core.contracts import ToolCall


@pytest.mark.parametrize(
    ("body", "anchor"),
    [
        (
            "AssertionError: old\nPython sandbox limit: fuel exhausted",
            "interpreter fuel limit",
        ),
        (
            "Traceback (most recent call last):\nAssertionError: old\n"
            "Python sandbox limit: fuel exhausted",
            "interpreter fuel limit",
        ),
        ("ValueError: invalid value; Python sandbox limit: bad", "Inspect the final exception"),
        (
            "Python sandbox limit: old\nTraceback (most recent call last):\n"
            "AssertionError: newer",
            "Check the failing input",
        ),
        (
            "Traceback (most recent call last):\nValueError: expected AssertionError",
            "Inspect the final exception",
        ),
        (
            "Traceback (most recent call last):\nAssertionError: ModuleNotFoundError: "
            "Standard library module 'x' was not found",
            "Check the failing input",
        ),
        (
            "Traceback (most recent call last):\r\nAssertionError\r\nstdout:\r\nhello",
            "Check the failing input",
        ),
        (
            "Traceback (most recent call last):\nModuleNotFoundError: Standard library "
            "module 'x' was not found\nDuring handling of the above exception:\n"
            "Traceback (most recent call last):\nAssertionError: business rule",
            "Check the failing input",
        ),
        (
            "Traceback (most recent call last):\nAssertionError: business rule\n"
            "PermissionError: This operation is not supported in this benchmark environment\n",
            "Check the failing input",
        ),
        (
            "Traceback (most recent call last):\nPermissionError: denied",
            "Inspect the final exception",
        ),
        (
            "Traceback (most recent call last):\nValueError: Operation not supported",
            "Inspect the final exception",
        ),
        (
            "Traceback (most recent call last):\nFileNotFoundError: [Errno 2] "
            "No usable temporary directory found in ['/tmp']",
            "This sandbox does not support file removal",
        ),
    ],
)
def test_run_python_failure_feedback(body, anchor):
    call = ToolCall("p", "run_python", {"command": "print(1)"})
    result = run_python(call, lambda cmd: (1, body))

    assert result.status == "failed"
    assert result.exit_code == 1
    assert result.output == body
    assert result.error == result.model_hint
    assert anchor in result.model_hint
