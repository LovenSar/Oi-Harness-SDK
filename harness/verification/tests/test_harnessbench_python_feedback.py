import pytest

from adapters.harnessbench.tools import fixture_failure_reason, run_python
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


@pytest.mark.parametrize("wire", [
    pytest.param('python -c "print(1)" && python -c "assert False"', id='source_and'),
    pytest.param('python -c "print(1)" ; python -c "assert False"', id='source_semi'),
    pytest.param('python -c "print(1)"; python -c "assert False"', id='source_attached'),
    pytest.param('python3 -c "print(1)"&&python -c "assert False"', id='source_and_attached'),
    pytest.param('py -c "print(1)"\npython -c "assert False"', id='source_newline'),
    pytest.param('python -c "print(1)"\r\npython -c "assert False"', id='source_crlf'),
    pytest.param('python -c a=1;b=2;print(a+b)', id='source_bare'),
    pytest.param('python lru_cache/lru.py arg; python retry_decorator/retry.py', id='file_attached'),
    pytest.param('python lru_cache/lru.py arg&&python retry_decorator/retry.py', id='file_and_attached'),
    pytest.param('python lru_cache/lru.py\npython retry_decorator/retry.py', id='file_newline'),
    pytest.param('python lru_cache/lru.py "&&" python lru_cache/lru.py', id='file_quoted_operator'),
    pytest.param('python lru_cache/lru.py \\; python lru_cache/lru.py', id='file_escaped_operator'),
    pytest.param('python lru_cache/lru.py\r\npython retry_decorator/retry.py', id='file_crlf'),
    pytest.param('python lru_cache/lru.py arg\\ && python lru_cache/lru.py "&&" python lru_cache/lru.py', id='file_space_escape_mix'),
    pytest.param('python lru_cache/lru.py arg\\\r\npython retry_decorator/retry.py', id='file_escaped_crlf'),
    pytest.param('python lru_cache/lru.py arg\xa0&&\xa0python lru_cache/lru.py "&&" python lru_cache/lru.py', id='file_unicode_space'),
    pytest.param("python -c 'print(1)#';unused", id='source_attachment_one'),
    pytest.param('python -c "print(1)";', id='source_terminal_separator'),
])
def test_run_python_rejects_ambiguous_shell_syntax(wire):
    result = run_python(
        ToolCall("r", "run_python", {"command": wire}),
        lambda _: pytest.fail("shell syntax reached the interpreter"),
    )
    assert result.status == "rejected"
    assert result.side_effect_unknown is False
    assert result.error.startswith("Shell pipes and redirections are unsupported.")
    assert fixture_failure_reason("run_python", result.status, result.error) == "python_shell"


@pytest.mark.parametrize("wire,rc", [
    pytest.param('python -c "print(1); assert True"', 0, id='single_pass'),
    pytest.param('python -c "print(1); assert False"', 1, id='single_fail'),
    pytest.param('python -c "import sys; assert sys.argv[1:] == [\'&&\', \';\']; print(\'ok\')" "&&" ";"', 0, id='source_literal'),
    pytest.param('python -c "import sys; assert sys.argv[1:] == [\'&&\', \';\']; print(\'ok\')" \\&\\& \\;', 0, id='source_escaped'),
    pytest.param('python -c "import sys; assert sys.argv[1:] == [\'x;y\']; print(\'ok\')" x\';\'y', 0, id='source_concat'),
    pytest.param("python -c 'a = 1; print(a)'", 0, id='source_quoter'),
    pytest.param('python -c "a = 1\nassert a == 1\nprint(a)"', 0, id='source_multiline'),
    pytest.param('python3 -c "import sys; assert sys.argv[1:] == [\'alpha beta\']; print(\'ok\')" "alpha beta"', 0, id='source_argv'),
    pytest.param('python lru_cache/lru.py && python retry_decorator/retry.py', 1, id='files_fail'),
    pytest.param('python lru_cache/lru.py ; python retry_decorator/retry.py', 1, id='files_semi_fail'),
    pytest.param('python lru_cache/lru.py && python3 lru_cache/lru.py', 0, id='files_pass'),
    pytest.param('python lru_cache/lru.py regular', 0, id='file_single'),
    pytest.param('python lru_cache/lru.py "a;b" \'x&&y\' ', 0, id='file_quoted_inline'),
    pytest.param('python lru_cache/lru.py a\\;b x\\&\\&y', 0, id='file_escaped_inline'),
    pytest.param('python lru_cache/lru.py "a"\'&&\'b', 0, id='file_argv_quotejoin'),
    pytest.param('  python lru_cache/lru.py \r\n ', 0, id='file_trailing_space'),
    pytest.param('python -c "print(\\"a; && b\\")"', 0, id='source_quote_escape'),
    pytest.param('python -c "import sys; assert sys.argv[1:] == [\'a&&b\']" a\'&&\'b', 0, id='source_quote_joined'),
    pytest.param(' \r\npython -c "import sys; assert sys.argv[1:] == [\'data\']" data\r\n ', 0, id='source_outer_space'),
    pytest.param('python -c print(1)', 0, id='source_nonseparator_bare'),
    pytest.param('python -c "print(1);"', 0, id='source_terminal_inside'),
])
def test_run_python_accepts_unambiguous_commands(wire, rc):
    seen = []
    result = run_python(
        ToolCall("r", "run_python", {"command": wire}),
        lambda command: (seen.append(command) or rc, "ok"),
    )
    assert result.status == ("completed" if rc == 0 else "failed")
    assert result.exit_code == rc
    assert seen == [wire]


def test_fixture_failure_reason_preserves_legacy_shell_error():
    legacy_error = (
        "Shell pipes and redirections are unsupported. Run python file.py with "
        "arguments only, or send plain Python source that performs the work in-process."
    )

    assert fixture_failure_reason("run_python", "rejected", legacy_error) == "python_shell"
    assert fixture_failure_reason("run_python", "rejected", "unknown error") is None
